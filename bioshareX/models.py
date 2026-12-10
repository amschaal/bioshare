import base64
import binascii
import os
import re
import subprocess

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.contrib.postgres.fields.array import ArrayField
from django.db import models
from django.db.models import Q
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.urls.base import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import strip_tags
from guardian.models import GroupObjectPermissionBase, UserObjectPermissionBase
from bioshareX.exceptions import IllegalPathException

from bioshareX.utils import check_symlinks_dfs, find_symlink, is_realpath, path_contains, paths_contain, test_path, get_all_symlinks


def pkgen():
    import random
    import string
    return ''.join(random.choice(string.ascii_lowercase + string.digits) for x in range(15))

class ShareStats(models.Model):
    share = models.OneToOneField('Share',unique=True,related_name='stats', on_delete=models.CASCADE)
    num_files = models.IntegerField(default=0)
    bytes = models.BigIntegerField(default=0)
    updated = models.DateTimeField(null=True)
    def hr_size(self):
        from bioshareX.utils import sizeof_fmt
        return sizeof_fmt(self.bytes)
    def can_update(self, min_hours_since_update=1):
        min_hours_since_update = min_hours_since_update or 1 # template is passing in None so we aren't getting default
        if not self.updated or (((timezone.now() - self.updated).total_seconds() // 3600) > min_hours_since_update):
            return True
        return False
    def update_stats(self, min_hours_since_update=1):
        if not self.can_update(min_hours_since_update):
            return
        from bioshareX.utils import get_share_stats

        #         if self.updated is None:
        stats = get_share_stats(self.share)
#         self.num_files = stats['files']
        self.bytes = stats['size']
        self.updated = timezone.now()
        self.save()

class Filesystem(models.Model):
    TYPE_STANDARD = 'STANDARD'
    TYPE_ZFS = 'ZFS'
    TYPES = ((TYPE_STANDARD,'Standard'),(TYPE_ZFS,'ZFS'))
    name = models.CharField(max_length=50)
    description = models.TextField()
    path = models.CharField(max_length=200)
    users = models.ManyToManyField(User, related_name='filesystems')
    type = models.CharField(max_length=20,choices=TYPES,default=TYPE_STANDARD)
    def __str__(self):
        return '%s: %s' %(self.name, self.path)

class FilePath(models.Model):
    path = models.CharField(max_length=200)
    name = models.CharField(max_length=50,null=True,blank=True)
    description = models.TextField(null=True,blank=True)
    regexes = ArrayField(models.CharField(max_length=200), blank=False)
    users = models.ManyToManyField(User, related_name='file_paths', blank=True)
    show_path = models.BooleanField(default=False)
    def is_valid(self, path):
        if not path_contains(self.path, path):
            return False
        if not self.regexes or len(self.regexes) == 0:
            return True
        for regex in self.regexes:
            if re.match(regex, path):
                return True
        return False
    def __str__(self):
        return '%s: %s' %(self.name, self.path) if self.name else self.path

class EmailFooter(models.Model):
    title = models.CharField(max_length=100)
    content = models.TextField(help_text='HTML content appended to share notification emails.')
    group = models.ForeignKey(Group, related_name='email_footers', on_delete=models.CASCADE)
    is_default = models.BooleanField(default=False, help_text='Use as the default footer for this group.')
    class Meta:
        ordering = ['group__name', 'title']
        constraints = [
            models.UniqueConstraint(fields=['group'], condition=Q(is_default=True),
                                    name='unique_default_footer_per_group')
        ]
    def __str__(self):
        return '%s (%s)' % (self.title, self.group.name)

class Share(models.Model):
    id = models.CharField(max_length=15,primary_key=True,default=pkgen)
    slug = models.SlugField(max_length=50,blank=True,null=True)
    parent = models.ForeignKey('self',null=True,blank=True, on_delete=models.RESTRICT)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now_add=True,null=True,blank=True)
    owner = models.ForeignKey(User, on_delete=models.PROTECT)
    name = models.CharField(max_length=125)
    secure = models.BooleanField(default=True)
    read_only = models.BooleanField(default=False)
    locked = models.BooleanField(default=False)
    notes = models.TextField(null=True,blank=True)
    tags = models.ManyToManyField('Tag')
    link_to_path = models.CharField(max_length=200,blank=True,null=True)
    filepath = models.ForeignKey(FilePath,blank=True,null=True, on_delete=models.RESTRICT)
    sub_directory = models.CharField(max_length=200,blank=True,null=True)
    real_path = models.CharField(max_length=200,blank=True,null=True,db_index=True)
    filesystem = models.ForeignKey(Filesystem, on_delete=models.PROTECT)
    path_exists = models.BooleanField(default=True)
    symlinks_found = models.DateTimeField(null=True)
    illegal_path_found = models.DateTimeField(null=True)
    last_checked = models.DateTimeField(null=True)
    last_data_access = models.DateTimeField(null=True)
    meta = models.JSONField(default=dict)
    email_footer = models.ForeignKey(EmailFooter, null=True, blank=True,
                                     on_delete=models.SET_NULL, related_name='shares')
    PERMISSION_VIEW = 'view_share_files'
    PERMISSION_DELETE = 'delete_share_files'
    PERMISSION_DOWNLOAD = 'download_share_files'
    PERMISSION_WRITE = 'write_to_share'
    PERMISSION_LINK_TO_PATH = 'link_to_path'
    PERMISSION_ADMIN = 'admin'
    PERMISSION_SHARE_READ_ONLY = 'share_read_only'
    def __str__(self):
        return self.name
    @property
    def slug_or_id(self):
        return self.slug if self.slug else self.id
    @staticmethod
    def get_by_slug_or_id(slug_or_id):
        return Share.objects.select_related('filesystem', 'filepath', 'owner').get(Q(id=slug_or_id)|Q(slug=slug_or_id))
    def update_last_modified(self,commit=True):
        self.updated = timezone.now()
        if commit:
            self.save()
    def get_url(self,subpath=None):
        if subpath:
            return reverse('list_directory',kwargs={'share':self.slug_or_id,'subpath':subpath})
        return reverse('list_directory',kwargs={'share':self.slug_or_id})
    def get_email_footer_html(self):
        from django.template.loader import render_to_string
        if self.email_footer:
            return self.email_footer.content
        return render_to_string('share/email_footer.txt')
    def get_stats(self, min_hours_since_update=None):
        stats = ShareStats.objects.get_or_create(share=self)[0]
        stats.update_stats(min_hours_since_update=min_hours_since_update)
        return stats
    @staticmethod
    def user_queryset(user,include_stats=True):
        from guardian.shortcuts import get_objects_for_user
        shares = get_objects_for_user(user, 'bioshareX.view_share_files')
#         query = Q(id__in=[s.id for s in shares])|Q(owner=user) if user.is_authenticated else Q(id__in=[s.id for s in shares])
        query = Q(id__in=shares)|Q(owner=user) if user.is_authenticated else Q(id__in=shares)
        if include_stats:
            return Share.objects.select_related('stats').filter(query)
        else:
            return Share.objects.filter(query)
    #Get a list of users with ANY permission.  Useful for getting lists of emails, etc.
    def get_users_with_permissions(self):
        return list( 
             set(
                 [uop.user for uop in ShareUserObjectPermission.objects.filter(content_object=self).select_related('user')] +
                 list(User.objects.filter(groups__in=ShareGroupObjectPermission.objects.filter(content_object=self).values_list('group_id',flat=True)))
                 )
             )
    @cached_property
    def share_permissions(self):
        from .permissions import SharePermissions
        return SharePermissions(self)
    def get_permissions(self,user_specific=False):
        return self.share_permissions.get_permissions(user_specific)
    def get_user_permissions(self,user,user_specific=False):
        return self.share_permissions.get_user_permissions(user, user_specific)
    def get_all_user_permissions(self,user_specific=False):
        return self.share_permissions.get_all_user_permissions(user_specific)
    def get_path(self):
        return os.path.join(self.filesystem.path,self.id)
    def get_link_path(self, add_trailing_slash=True):
        if self.link_to_path and add_trailing_slash:
            return os.path.join(self.link_to_path, '')
        return None
    def get_subshare_link_path(self):
        if self.parent:
            return os.path.join(self.parent.get_path(), self.sub_directory)
    def get_zfs_path(self):
        if not getattr(settings,'ZFS_BASE',False) or not self.filesystem.type == Filesystem.TYPE_ZFS:
            return None
        return os.path.join(settings.ZFS_BASE,self.id)
    def get_realpath(self):
        return os.path.realpath(self.get_path())
    def check_path(self,subdir=None):
        path = self.get_path()
        if subdir:
            path = os.path.join(path,subdir)
        return os.path.exists(path)
    def get_removed_path(self):
        return os.path.join(settings.REMOVED_FILES_ROOT,self.id)
    def get_path_type(self,subpath):
        full_path = os.path.join(self.get_path(),subpath)
        if os.path.isfile(full_path):
            return 'file'
        elif os.path.isdir(full_path):
            return 'directory'
        else:
            return None
    def create_folder(self,name,subdir=None):
        os.umask(settings.UMASK)
        # Defense-in-depth: reject traversal in name/subdir regardless of caller.
        test_path(name)
        if subdir:
            test_path(subdir)
        path = self.get_path() if subdir is None else os.path.join(self.get_path(),subdir)
        if os.path.exists(path):
            folder_path = os.path.join(path,name)
            if not os.path.exists(folder_path):
                os.makedirs(folder_path)
            else:
                raise IllegalPathException('Unable to create directory, path already exists.')
        return folder_path
    def delete_path(self,subpath):
        import shutil
        if subpath is None or subpath == '':
            return False
        # test_path() is stricter than the old `count('..')` check: it also rejects
        # absolute paths and leading '~' (os.path.join would otherwise let an
        # absolute subpath escape the share). Raises -> return False, preserving the
        # existing False-on-invalid contract.
        try:
            test_path(subpath)
        except Exception:
            return False
        path = os.path.join(self.get_path(),subpath)
        if os.path.exists(path):
            if os.path.isfile(path):
                os.remove(path)
                return True
            elif os.path.isdir(path):
                shutil.rmtree(path)
                return True
        return False
    def add_tags(self,tags,save=True):
        tag_list = []
        for tag in tags:
            tag = tag.strip()
            if len(tag) > 2 :
                tag_list.append(Tag.objects.get_or_create(name=tag)[0])
        self.tags.set(tag_list)
        if save:
            self.save()
    def set_tags(self,tags,save=True):
        self.tags.clear()
        self.add_tags(tags,save)
    def move_path(self,item_subpath,destination_subpath=''):
        os.umask(settings.UMASK)
        import shutil
        # Validate both source and destination (the old check only covered the
        # destination, leaving item_subpath traversal to the caller).
        try:
            test_path(item_subpath)
            test_path(destination_subpath)
        except Exception:
            return False
        destination_path = os.path.join(self.get_path(),destination_subpath)
        if destination_path != os.path.realpath(destination_path):
            return False
        item_path = os.path.join(self.get_path(),item_subpath)
        if os.path.exists(destination_path):
            shutil.move(item_path,destination_path)
            return True
        else:
            return False
    def move_share(self,filesystem):
        os.umask(settings.UMASK)
        import shutil
        new_path = os.path.join(filesystem.path, self.id)
        if self.link_to_path and os.path.islink(self.get_path()):
            self.check_link_path()
            self.unlink()
            os.symlink(self.link_to_path,new_path)
        else:
            shutil.move(self.get_path(),new_path)
        self.filesystem = filesystem
    def check_link_path(self):
        if self.parent:
            if not path_contains(self.parent.get_path(), self.link_to_path,real_path=False):
                raise Exception('Subshare must be under the real share.')
        elif self.link_to_path:
            test_path(self.link_to_path,allow_absolute=True)
            if not paths_contain(settings.LINK_TO_DIRECTORIES,self.link_to_path):
                raise Exception('Path not allowed.')
    def is_realpath(self, subpath=None):
        return is_realpath(self.get_path(), subpath)
    @property
    def contains_symlinks(self):
        return find_symlink(self.get_path())
    def check_paths_old(self, check_symlinks=True):
        message = None
        self.path_exists = self.check_path()
        if self.path_exists:
            self.real_path = os.path.realpath(self.get_path())
            if check_symlinks:
                if self.link_to_path or self.contains_symlinks:
                    self.symlinks_found = timezone.now()
                    try:
                        check_symlinks_dfs(self.get_path())
                        self.illegal_path_found = None
                        # self.locked = False
                    except IllegalPathException as e:
                        message = str(e)
                        if not self.locked:
                            ShareLog.create(share=self,action=ShareLog.ACTION_ERROR, text='Illegal path exception: {}'.format(message))
                        self.illegal_path_found = timezone.now()
                        self.locked = True
                else:
                    self.symlinks_found = None
                    self.illegal_path_found = None
        self.last_checked = timezone.now()
        self.save()
        return message
    def check_paths(self, check_symlinks=True, save=True):
        # save=False leaves recording the result to the caller.  The save here
        # writes every column of the row, as this instance has them.
        self.path_exists = self.check_path()
        if self.path_exists:
            self.real_path = os.path.realpath(self.get_path())
            if check_symlinks:
                self.meta['symlinks'] = get_all_symlinks(self.get_path())
                if self.link_to_path or len(self.meta['symlinks']) > 0:
                    self.symlinks_found = timezone.now()
                    self.illegal_path_found = None
                    for link in self.meta['symlinks']:
                        if link['error']:
                            self.illegal_path_found = timezone.now()
                            self.locked = True
                            break
                else:
                    self.symlinks_found = None
                    self.illegal_path_found = None
        self.last_checked = timezone.now()
        if save:
            self.save()
    def create_link(self):
        os.umask(settings.UMASK)
        self.check_link_path()
        if self.link_to_path:
            os.symlink(self.link_to_path,self.get_path())
    def unlink(self):
        path = self.get_path()
        if os.path.islink(path):
            os.unlink(path)
    def create_archive_stream(self,items,subdir=None):
        from os.path import isdir, isfile

        from zipfile import ZIP_DEFLATED
        from zipstream import ZipStream
        from django.http.response import StreamingHttpResponse
        from bioshareX.utils import get_total_size, zipdir
        from settings.settings import ZIPFILE_SIZE_LIMIT_BYTES
        # Defense-in-depth: reject traversal in subdir/items regardless of caller.
        if subdir:
            test_path(subdir)
        for item in items:
            test_path(item)
        path = self.get_path() if subdir is None else os.path.join(self.get_path(),subdir)
        if not os.path.exists(path):
            raise Exception('Invalid subdirectory provided')
        share_path = self.get_path()
        z = ZipStream(compress_type=ZIP_DEFLATED)
        total_size = get_total_size([os.path.join(path,item) for item in items])
        if total_size > ZIPFILE_SIZE_LIMIT_BYTES:
            raise Exception("%d bytes is above bioshare's limit for creating zipfiles, please use rsync or wget instead" % (total_size))
        for item in items:
            item_path = os.path.join(path,item)
            if not os.path.exists(item_path):
                raise Exception("File or folder: '%s' does not exist" % (item))
            if isfile(item_path):
                item_name = item#os.path.join(self.id,item)
                z.add_path(item_path,arcname=item_name)
            elif isdir(item_path):
                zipdir(share_path,item_path,z)
        from datetime import datetime
        zip_name = 'archive_'+datetime.now().strftime('%Y_%m_%d__%H_%M_%S')+'.zip'
        response = StreamingHttpResponse(z, content_type='application/zip')
        response['Content-Disposition'] = 'attachment; filename={}'.format(zip_name)
        return response
Share._meta.permissions = (
            (Share.PERMISSION_VIEW, 'View share files'),
            (Share.PERMISSION_DELETE, 'Delete share files'),
            (Share.PERMISSION_DOWNLOAD, 'Download share files'),
            (Share.PERMISSION_WRITE, 'Write to share'),
            (Share.PERMISSION_LINK_TO_PATH, 'Link to a specific path'),
            (Share.PERMISSION_ADMIN, 'Administer'),
            (Share.PERMISSION_SHARE_READ_ONLY, 'Share read only'),
        )    

def share_post_save(sender, **kwargs):
    if kwargs['created'] and not kwargs.get('raw',False):
        os.umask(settings.UMASK)
        instance = kwargs['instance']
        path = instance.get_path()
        import grp
        import pwd
        if not os.path.exists(path):
            if instance.link_to_path:
                instance.create_link()
            else:
                from settings.settings import FILES_GROUP, FILES_OWNER
                if instance.get_zfs_path():
                    command = getattr(settings, 'ZFS_CREATE_COMMAND', ['zfs','create'])
                    subprocess.check_call(command + [instance.get_zfs_path()], timeout=settings.SUBPROCESS_TIMEOUT)
                else:
                    os.makedirs(path)
                uid = pwd.getpwnam(FILES_OWNER).pw_uid
                gid = grp.getgrnam(FILES_GROUP).gr_gid
        if not instance.real_path:
            instance.real_path = os.path.realpath(instance.get_path())
            instance.save()
post_save.connect(share_post_save, sender=Share)

@receiver(pre_save, sender=Share)
def share_pre_save(sender, instance, **kwargs):
    try:
        old_share = Share.objects.get(pk=instance.pk)
        if instance.filesystem.pk != old_share.filesystem.pk:
            old_share.move_share(instance.filesystem)
        elif instance.link_to_path and instance.link_to_path != old_share.link_to_path:
            old_share.unlink()
            instance.create_link()
    except Share.DoesNotExist as e:
        pass
        
def share_post_delete(sender, instance, **kwargs):
    path = instance.get_path()
    import shutil
    if os.path.islink(path):
        instance.unlink()
    elif instance.get_zfs_path():
        command = getattr(settings, 'ZFS_DESTROY_COMMAND', ['zfs','destroy'])
        subprocess.check_call(command + [instance.get_zfs_path()], timeout=settings.SUBPROCESS_TIMEOUT)
    else:
        if os.path.isdir(path):
            shutil.rmtree(path)
post_delete.connect(share_post_delete, sender=Share)

class Tag(models.Model):
    name = models.CharField(blank=False,null=False,max_length=30,primary_key=True)
    def __str__(self):
        return self.name
    def to_html(self):
        return '<span class="tag">%s</span>'%self.name
    def clean(self):
        self.name = strip_tags(self.name)
class MetaData(models.Model):
    share = models.ForeignKey(Share, on_delete=models.CASCADE)
    subpath = models.CharField(max_length=250,null=True,blank=True)
    notes = models.TextField(blank=True,null=True)
    tags = models.ManyToManyField(Tag)
    class Meta:
        unique_together = (("share", "subpath"),)
    @staticmethod
    def get_or_none(share,subpath):
        try:
            return MetaData.objects.get(share=share,subpath=subpath)
        except MetaData.DoesNotExist:
            return None
    def to_dict(self):
        return {'tags':self.tags.all(),'notes':self.notes}
    def json(self):
        return {'tags':[tag.name for tag in self.tags.all()],'notes':self.notes}
class SSHKey(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    name = models.CharField(max_length=50)
    key = models.TextField(blank=False,null=False)

    # Public key algorithms accepted for storage. Everything here is offered by
    # paramiko as a client key type and understood by OpenSSH, so one stored key
    # serves both the rsync path (authorized_keys) and SFTP publickey auth.
    # ssh-dss is deliberately absent: it is disabled at SSH negotiation too, in
    # BioshareSFTPServer.DISABLED_ALGORITHMS.
    KEY_TYPES = (
        'ssh-rsa',
        'ssh-ed25519',
        'ecdsa-sha2-nistp256',
        'ecdsa-sha2-nistp384',
        'ecdsa-sha2-nistp521',
    )

    def create_authorized_key(self):
        key_type, key = self.parse_key(self.key)
        username = self.user.username
        # The username is interpolated into an authorized_keys line whose forced
        # command="... rsync <username>" restricts the key. Any CR/LF, quote, or
        # whitespace would let a crafted username break out of the forced command
        # or inject an additional key line, so reject it (defense-in-depth:
        # usernames are emails today and can't contain these).
        if any(c in username for c in '\r\n"\\\t '):
            raise Exception('Illegal characters in username for authorized_keys')
        return 'command="%s %s/manage.py rsync %s" %s %s %s' % (settings.PYTHON_BIN, settings.CURRENT_DIR, username, key_type, key, username)
    def get_key(self):
        return self.extract_key(self.key)
    @property
    def stored_body(self):
        """The base64 body as stored, taken without validating it, or None.

        get_key() raises for a row that no longer parses -- one predating
        validation, or one the stricter parse_key now refuses. Such a row may
        still have a line in authorized_keys, written from this same field, so
        deleting it has to be able to name that line. Only ever compare this
        for equality: unvalidated, it is not safe to match as a substring.
        """
        fields = (self.key or '').split()
        return fields[1] if len(fields) > 1 else None
    @classmethod
    def with_body(cls, body):
        """Stored keys whose body is exactly `body`.

        `key__contains` only narrows the candidates: rows written before keys
        were normalised carry a comment, so the column cannot be compared whole,
        and a substring match alone would also hit any key that merely contains
        this one's text.
        """
        return [key for key in cls.objects.filter(key__contains=body)
                if key.stored_body == body]
    @property
    def blob(self):
        """The key in SSH wire format, for comparison against a key presented
        over the wire (paramiko hands us those as `PKey.asbytes()`)."""
        return base64.b64decode(self.get_key())

    # Smallest RSA modulus OpenSSH itself will load (SSH_RSA_MINIMUM_MODULUS_SIZE).
    RSA_MIN_BITS = 1024
    # Bytes per coordinate; a point is 0x04 followed by two of them (RFC 5656 §3.1).
    ECDSA_COORDINATE_BYTES = {'nistp256': 32, 'nistp384': 48, 'nistp521': 66}

    @classmethod
    def parse_key(cls, full_key):
        """Split one authorized_keys-style line into (key_type, base64 body).

        Replaces an ssh-rsa-only regex that also required a trailing comment, so
        ed25519/ecdsa keys and comment-less keys are now storable. Raises
        ValueError on anything that doesn't parse; callers that surface this to
        a user are expected to catch it.

        The body is accepted only if it is the canonical encoding of a complete
        key of the declared type. That makes "same text" and "same key" the
        same thing, which the duplicate check and deletion both depend on. A
        body holding just the algorithm name used to pass, and is a textual
        prefix of every real key of that type.
        """
        # One key per input. Taking the first two tokens of a longer file would
        # parse a line the upload form's ssh-keygen check never vouched for:
        # ssh-keygen accepts a file if any one line in it is a key.
        lines = (full_key or '').strip().splitlines()
        if not lines:
            raise ValueError('Unable to parse key')
        if len(lines) > 1:
            raise ValueError('Expected a single public key on one line')
        fields = lines[0].split()
        if len(fields) < 2:
            raise ValueError('Unable to parse key')
        key_type, body = fields[0], fields[1]
        if key_type not in cls.KEY_TYPES:
            raise ValueError('Unsupported key type: %s' % key_type)
        try:
            decoded = base64.b64decode(body, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError('Key body is not valid base64')
        # b64decode ignores the unused low bits of a padded final group, so
        # several texts decode to one blob. Accept only the one b64encode gives.
        if base64.b64encode(decoded).decode() != body:
            raise ValueError('Key body is not valid base64')
        cls._check_blob(key_type, decoded)
        return key_type, body
    @staticmethod
    def _wire_fields(blob):
        """Split a wire-format blob into its length-prefixed strings, requiring
        that they account for every byte."""
        fields, offset = [], 0
        while offset < len(blob):
            length = int.from_bytes(blob[offset:offset + 4], 'big')
            offset += 4
            if offset > len(blob) or length > len(blob) - offset:
                raise ValueError('Key body is truncated')
            fields.append(blob[offset:offset + length])
            offset += length
        return fields
    @staticmethod
    def _is_positive_mpint(value):
        """A non-zero, non-negative mpint in its minimal form (RFC 4251 §5)."""
        if not value or value[0] & 0x80:
            return False
        return value[0] != 0 or (len(value) > 1 and bool(value[1] & 0x80))
    @classmethod
    def _check_blob(cls, key_type, blob):
        """Raise ValueError unless `blob` is a whole public key of `key_type`:
        the fields that type defines (RFC 4253 §6.6, RFC 5656 §3.1, RFC 8709 §4),
        each well formed, and nothing else."""
        fields = cls._wire_fields(blob)
        # The wire format repeats the algorithm name as its first string.
        # Requiring the two to agree means a stored key can never claim one type
        # while carrying another -- which would otherwise produce an
        # authorized_keys line OpenSSH rejects, or a mismatch at SFTP auth.
        if not fields or fields[0] != key_type.encode():
            raise ValueError('Key body does not match its declared type')
        params = fields[1:]
        if key_type == 'ssh-rsa':
            # exponent, then modulus
            complete = (len(params) == 2
                        and all(cls._is_positive_mpint(param) for param in params)
                        and int.from_bytes(params[1], 'big').bit_length() >= cls.RSA_MIN_BITS)
        elif key_type == 'ssh-ed25519':
            complete = len(params) == 1 and len(params[0]) == 32
        else:
            # curve name, then an uncompressed point
            curve = key_type.rsplit('-', 1)[-1]
            complete = (len(params) == 2
                        and params[0] == curve.encode()
                        and len(params[1]) == 1 + 2 * cls.ECDSA_COORDINATE_BYTES[curve]
                        and params[1][:1] == b'\x04')
        if not complete:
            raise ValueError('Key body is not a complete %s public key' % key_type)
    @staticmethod
    def extract_key(full_key):
        return SSHKey.parse_key(full_key)[1]

class ShareLog(models.Model):
    ACTION_FILE_ADDED = 'File Added'
    ACTION_FOLDER_CREATED = 'Folder Created'
    ACTION_LINK_CREATED = 'Link Created'
    ACTION_LINK_DELETED = 'Link Deleted'
    ACTION_DELETED = 'File(s)/Folder(s) Deleted'
    ACTION_MOVED = 'File(s)/Folder(s) Moved'
    ACTION_RENAMED = 'File/Folder Renamed'
    ACTION_RSYNC = 'Files rsynced'
    ACTION_ERROR = 'Error'
    ACTION_PERMISSIONS_UPDATED = 'Permissions updated'
    ACTION_USER_EMAILED = 'User emailed'
    share = models.ForeignKey(Share, related_name="logs", on_delete=models.CASCADE)
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT)
    timestamp = models.DateTimeField(auto_now_add=True)
    action = models.CharField(max_length=30,null=True,blank=True)
    text = models.TextField(null=True,blank=True)
    paths = models.JSONField()
    class Meta:
        # Supports per-share log retrieval ordered by time (the FK index on
        # `share` alone doesn't help the timestamp ordering) on this
        # continuously-growing table.
        indexes = [
            models.Index(fields=['share', 'timestamp'], name='sharelog_share_ts_idx'),
        ]
    @staticmethod
    def create(share,action,user=None,text='',paths=[],subdir=None,share_updated=True):
        if subdir:
            paths = [os.path.join(subdir,path) for path in paths]
        log = ShareLog.objects.create(share=share,user=user,action=action,text=text,paths=paths)
        if share_updated:
            share.update_last_modified()
        return log


class Message(models.Model):
    created = models.DateTimeField(auto_now_add=True)
    title = models.CharField(max_length=50)
    description = models.TextField(null=True,blank=True)
    active = models.BooleanField(default=True)
    expires = models.DateField(null=True,blank=True)
    viewed_by = models.ManyToManyField(User)
    def __str__(self):
        return self.title

class GroupProfile(models.Model):
    group = models.OneToOneField(Group,related_name='profile', on_delete=models.PROTECT)
    created = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User,on_delete=models.PROTECT)
    description = models.TextField(blank=True,null=True)

class UserProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.RESTRICT, related_name='created_users')
    def __str__(self):
        return f"{self.user.username}'s profile"

"""
    Make permissions more efficient to check by having a direct foreign key:
    http://django-guardian.readthedocs.io/en/stable/userguide/performance.html#direct-foreign-keys
"""

class ShareUserObjectPermission(UserObjectPermissionBase):
    content_object = models.ForeignKey(Share,related_name='user_permissions', on_delete=models.CASCADE)

class ShareGroupObjectPermission(GroupObjectPermissionBase):
    content_object = models.ForeignKey(Share,related_name='group_permissions', on_delete=models.CASCADE)

def group_shares(self):
    return Share.objects.filter(group_permissions__group=self)
Group.shares = property(group_shares)

def user_permission_codes(self):
    return [p.codename for p in self.user_permissions.all()]
User.permissions = user_permission_codes

def can_link(self):
    return settings.ENABLE_SYMLINKS and self.has_perm('bioshareX.link_to_path') and self.file_paths.exists()
User.can_link = property(can_link)

Group._meta.permissions += (('manage_group', 'Manage group'),)
User._meta.ordering = ['username']

def lowercase_user(sender, instance, **kwargs):
    # Never lowercase guardian's anonymous user: get_anonymous_user() looks the
    # row up by exact ANONYMOUS_USER_NAME, so rewriting it breaks all anonymous
    # access on databases created after this signal was introduced.
    if instance.username == getattr(settings, 'ANONYMOUS_USER_NAME', 'AnonymousUser'):
        return
    if instance.username != instance.username.lower() or instance.email != instance.email.lower():
        User.objects.filter(id=instance.id).update(username=instance.username.lower(),email=instance.email.lower())
post_save.connect(lowercase_user, sender=User)

def create_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.create(user=instance)

post_save.connect(create_profile, sender=User)