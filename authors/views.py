import uuid

import requests
from django.core.paginator import Paginator
from django.shortcuts import redirect, render, get_object_or_404
from django.contrib.auth.decorators import login_required
from django import forms
from django.contrib import messages
from django.contrib.auth.forms import UserCreationForm
from requests.auth import HTTPBasicAuth

from entries.models import Entry
from .api_views import sync_author_entries
from .models import Author
from social import services as follow_svc
from social.models import Follow
from social import services as svc
from .utils import get_remote_node_for_url
from authors.api_views import _get_or_create_remote_author


class ProfileEditForm(forms.ModelForm):
    class Meta:
        model = Author
        fields = ['display_name', 'bio', 'profile_image', 'github']
        widgets = {
            'bio': forms.Textarea(attrs={'rows': 3, 'placeholder': 'Tell us about yourself.'}),
        }


@login_required
def edit_profile(request, author_id):
    author = get_object_or_404(Author, id=author_id, user=request.user)
    if request.method == 'POST':
        form = ProfileEditForm(request.POST, instance=author)
        if form.is_valid():
            form.save()
            return redirect('authors:author_profile', author_id=author.id)
    else:
        form = ProfileEditForm(instance=author)
    return render(request, 'authors/edit_profile.html', {'form': form, 'author': author})


def profile_view(request, author_id):
    author = get_object_or_404(Author, id=author_id)

    if author.user is None:
        # We assume if user is None, it's a remote author
        sync_author_with_remote(author)
        sync_author_entries(author)

    # Get all entries by this author (including deleted ones) and order
    # by both `-updated_at` and `-published_at` for proper sorting.
    all_entries = Entry.objects.filter(author=author, is_deleted=False).order_by('-updated_at', '-published_at')

    is_remote_author = (author.user is None)

    # Hide FRIENDS and UNLISTED posts for non-owners
    if not (
        request.user.is_authenticated
        and hasattr(request.user, "author")
        and request.user.author.id == author.id
    ):
        all_entries = all_entries  # No additional filtering here; it's already set

    # Filter entries the current user is allowed to see
    visible_posts = [
        entry for entry in all_entries if svc.can_view_entry_on_profile(request.user, entry)
    ]

    # Determine if the current user is following the profile author
    is_following = False
    pending_requests_count = 0
    if request.user.is_authenticated and hasattr(request.user, "author"):
        if author.id != request.user.author.id:
            is_following = follow_svc.display_follow_for_viewer(request.user.author, author)
        else:
            pending_requests_count = Follow.objects.filter(to_author=author, status="pending").count()

    return render(request, 'authors/profile.html', {
        'author': author,
        'posts': visible_posts,
        'is_following': is_following,
        'pending_requests_count': pending_requests_count,
        'is_remote_author': is_remote_author,
    })

def authors_list_view(request):
    authors = Author.objects.all().order_by('display_name')
    paginator = Paginator(authors, 10)  # 10 per page
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    return render(request, 'authors/authors_list.html', {
        'page_obj': page_obj
    })


def signup(request):
    if request.method == 'POST':
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            author = Author.objects.create(
                user=user,
                display_name=user.username,
                is_approved=False
            )
            messages.success(request, 'Account created! Waiting for admin approval.')
            return redirect('login')
    else:
        form = UserCreationForm()
    return render(request, 'registration/signup.html', {'form': form})


@login_required
def pending_approval(request):
    if request.user.is_staff or (hasattr(request.user, 'author') and request.user.author.is_approved):
        return redirect('home')
    return render(request, 'authors/pending_approval.html')

# Show the find remote author form
@login_required
def find_remote_author_page(request):
    return render(request, 'authors/find_remote.html')

def sync_author_with_remote(author):

    host = author.host
    if not host:
        return False

    remote_node = get_remote_node_for_url(host)
    if not remote_node:
        # We don't know this node, can't update.
        return False

    # Prepare the URL
    # If the author.url is the ID, use that.
    target_url = author.url

    try:
        # ATTEMPT 1: Authenticated Request
        response = requests.get(
            target_url,
            auth=HTTPBasicAuth(remote_node.username, remote_node.password),
            headers={'Accept': 'application/json'},
            timeout=5  # Short timeout so page loads don't hang forever
        )

        # ATTEMPT 2: Anonymous Retry for nodes which dont require auth
        if response.status_code == 403:
            response = requests.get(
                target_url,
                headers={'Accept': 'application/json'},
                timeout=5
            )

        if response.status_code == 200:
            data = response.json()

            author.display_name = data.get('displayName', author.display_name)
            author.github = data.get('github', author.github)
            author.profile_image = data.get('profileImage', author.profile_image)
            author.bio = data.get('bio', author.bio)

            author.save()
            return True

    except Exception as e:
        return False

    return False

@login_required
def fetch_remote_author(request):
    if request.method != 'POST':
        return redirect('home')

    remote_url = request.POST.get('remote_author_url', '').strip()
    if not remote_url:
        messages.error(request, 'Please enter a valid URL')
        return redirect('authors:find_remote_author_page')

    if '/api/authors/' not in remote_url:
        remote_url = remote_url.replace('/authors/', '/api/authors/', 1)
    if not remote_url.endswith('/'):
        remote_url = remote_url + '/'

    remote_node = get_remote_node_for_url(remote_url)
    if not remote_node:
        messages.error(request, 'This node is not in our network. Ask your admin to add it.')
        return redirect('authors:find_remote_author_page')

    try:
        response = requests.get(
            remote_url,
            auth=HTTPBasicAuth(remote_node.username, remote_node.password),
            headers={'Accept': 'application/json'},
            timeout=10
        )
        if response.status_code == 403:
            response = requests.get(
                remote_url,
                headers={'Accept': 'application/json'},
                timeout=10
            )

        if response.status_code == 200:
            try:
                author_data = response.json()
            except ValueError:
                messages.error(request, 'Remote node returned invalid JSON.')
                return redirect('authors:find_remote_author_page')
            try:
                remote_author = _get_or_create_remote_author(author_data)

                messages.success(request, f'remote author: {remote_author.display_name}')
                return redirect('authors:author_profile', author_id=remote_author.id)
            except Exception as e:
                messages.error(request, f'Error saving author to DB: {str(e)}')
                return redirect('authors:find_remote_author_page')

        else:
            error_detail = response.text[:300]
            if len(response.text) > 300:
                error_detail += "..."
            messages.error(request, f"Could not fetch author (Status {response.status_code}): {error_detail}")
            return redirect('authors:find_remote_author_page')

    except requests.exceptions.RequestException as e:
        messages.error(request, f'Network connection failed: {str(e)}')
        return redirect('authors:find_remote_author_page')
    except Exception as e:
        messages.error(request, f'Unexpected Error: {str(e)}')
        return redirect('authors:find_remote_author_page')
